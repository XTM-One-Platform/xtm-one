# SPDX-License-Identifier: Apache-2.0

"""CTEM case notes are written for a person (#4361).

The remediation outcome note is markdown with the options by their label, never
their key; an agent note keeps ids, keys and tool names out of its prose (moved
to a References line, never dropped) and opens with a short headline; the
History headline of a markdown note is plain text.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from app.services.ctem.cases import case_audit as audit
from app.services.ctem.cases import decision_notes
from app.services.ctem.decisions import remediation_decision as rd

NOW = datetime(2026, 12, 8, 21, 0, tzinfo=UTC)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

OPTIONS = rd.parse_options(
    [
        {"key": "act_now", "label": "Upgrade nginx to 1.27.4", "residual_risk": "low"},
        {"key": "defer", "label": "Defer to the next window", "time_to_apply": "14 days"},
        {"key": "accept_risk", "label": "Accept the risk"},
    ]
)


def _prose_and_refs(note: str) -> tuple[str, str]:
    body, _, refs = note.partition(audit.REFERENCES_HEAD)
    return body, refs


def test_a_waiting_outcome_note_is_a_headline_and_one_bullet_per_option_by_label() -> None:
    note = rd.outcome_note(rd.Decision(True, "the expected loss is unknown"), OPTIONS)
    lines = note.splitlines()
    assert lines[0] == "**Remediation decision waits for a person**"
    assert lines[1] == "The expected loss is unknown."
    bullets = [line for line in lines if line.startswith("- ")]
    assert bullets == [
        "- **Upgrade nginx to 1.27.4:** residual risk: low",
        "- **Defer to the next window:** time to apply 14 days",
        "- **Accept the risk:** no details given",
    ]
    for key in ("act_now.", "defer.", "accept_risk."):
        assert key not in note


def test_a_decided_outcome_note_names_the_option_by_label_and_keeps_its_preconditions() -> None:
    options = rd.parse_options(
        [{"key": "A", "label": "Archive the repository", "irreversible": True, "preconditions": ["check no secrets"]}]
    )
    note = rd.outcome_note(rd.Decision(False, "answered by a person", chosen="A"), options)
    assert note.startswith("**Remediation decided: Archive the repository**")
    assert decision_notes.preconditions_of_note(note) == ["check no secrets"]
    assert audit.headline({"kind": "note", "reason": note}) == "Remediation decided: Archive the repository"


def test_pre_4361_notes_are_no_longer_read() -> None:
    old = "Remediation option A: decided by policy\nBefore applying option A: check one; check two\nA. Archive: x"
    assert decision_notes.preconditions_of_note(old) == []
    assert not any(old.startswith(p.rstrip("%")) for p in decision_notes.DECIDED_NOTE_LIKE)


def test_ids_keys_and_tool_names_move_to_the_references_line() -> None:
    run = "1b2c3d4e-0000-4a4a-8b8b-1234567890ab"
    note = audit.readable_note(
        f"Run {run} checked work item office:x via find_assets_running and gate ctem.remediation.decision.",
        now=NOW,
    )
    prose, refs = _prose_and_refs(note)
    assert not _UUID.search(prose)
    for token in ("office:x", "find_assets_running", "ctem.remediation.decision"):
        assert token not in prose
        assert token in refs
    assert run in refs
    # The refs of the audit trail still read the run by its word.
    assert {"kind": "run", "id": run, "full": True} in audit.refs({"kind": "note", "reason": note})


_DANGLING = re.compile(r"\b(in|on|with|via|and|of)\s*(?:[.,;:)]|$)", re.IGNORECASE | re.MULTILINE)


def test_no_sentence_is_left_on_a_dangling_word_after_the_guard() -> None:
    """UX round 1 on #4375, B1: a moved token leaves a numbered marker, never a broken sentence."""
    for text in (
        "Read with find_assets_running in run 1b2c3d4e-0000-4a4a-8b8b-1234567890ab.",
        "Next: the remediation decision (gate ctem.remediation.decision) waits on work item ctem:remediation:8697dab6.",
        "Run 1b2c3d4e-0000-4a4a-8b8b-1234567890ab checked work item office:x via find_assets_running and gate ctem.remediation.decision.",
    ):
        prose, refs = _prose_and_refs(audit.readable_note(text, now=NOW))
        assert not _DANGLING.search(prose), prose
        assert "[1]" in prose and "[1] " in refs
    note = audit.readable_note("Read with find_assets_running in run 1b2c3d4e-0000-4a4a-8b8b-1234567890ab.", now=NOW)
    assert note.splitlines()[0] == "Read with [1] in run [2]."
    assert note.endswith("References: [1] find_assets_running; [2] run 1b2c3d4e-0000-4a4a-8b8b-1234567890ab")


def test_a_tool_named_via_is_listed_by_its_name_alone() -> None:
    """UX round 2 on #4375, B4: "via" stays in the prose and never on the References entry."""
    note = audit.readable_note("Checked again via find_assets_running.", now=NOW)
    assert note.splitlines()[0] == "Checked again via [1]."
    assert note.endswith("References: [1] find_assets_running")
    assert "[1] via" not in note


def test_a_token_named_twice_keeps_one_marker() -> None:
    note = audit.readable_note(
        "Run 1b2c3d4e-0000-4a4a-8b8b-1234567890ab failed; run 1b2c3d4e-0000-4a4a-8b8b-1234567890ab retried."
    )
    prose, refs = _prose_and_refs(note)
    assert prose.count("[1]") == 2 and "[2]" not in prose
    assert refs.strip() == "[1] Run 1b2c3d4e-0000-4a4a-8b8b-1234567890ab"


def test_the_first_line_is_a_short_headline_and_nothing_is_dropped() -> None:
    long = "Scoping verdict: proven affected. " + "The asset runs the vulnerable build on every node " * 4
    note = audit.readable_note(long.strip(), now=NOW)
    first = note.splitlines()[0]
    assert len(first) <= audit.NOTE_HEADLINE_MAX
    assert first == "Scoping verdict: proven affected."
    assert "every node" in note


def test_addresses_times_and_plain_words_stay_in_the_prose() -> None:
    text = "Ticket opened at https://jira.example.com/browse/SEC-12 at 10:30, owner ops@example.com."
    assert audit.readable_note(text, now=NOW) == text


def test_a_note_quoting_running_versions_gets_its_read_time() -> None:
    note = audit.readable_note("Assets still running 11.0.9 on two hosts.", now=NOW)
    assert "as of 2026-12-08 21:00 UTC" in note
    already = "Assets still running 11.0.9 as of 8 Dec."
    assert audit.readable_note(already, now=NOW) == already


def test_a_scoping_verdict_still_reads_after_the_guard() -> None:
    from app.services.ctem.cases import scoping_verdicts

    note = audit.readable_note("Verdict scoping: proven affected (task c3636c8b).", now=NOW)
    assert scoping_verdicts.scoping_verdict(note) == scoping_verdicts.SCOPING_AFFECTED


def test_a_note_with_its_own_references_keeps_its_prose_and_one_references_line() -> None:
    """#4581: a plain snake_case word stays, and the note's own References line is never doubled."""
    text = (
        "Not relevant: the Censys tls_findings lines point to a decommissioned host.\n\n"
        "References: [1] 131993ba; [2] fe8996d3"
    )
    note = audit.readable_note(text)
    assert note == text
    assert note.count(audit.REFERENCES_HEAD) == 1
    assert "Censys tls_findings lines" in note


def test_a_new_reference_continues_the_numbering_of_the_existing_line() -> None:
    """#4581: a UUID in the prose becomes the next number on the note's own References line."""
    run = "1b2c3d4e-0000-4a4a-8b8b-1234567890ab"
    note = audit.readable_note(f"Checked in run {run}.\n\nReferences: [1] X")
    assert note.count(audit.REFERENCES_HEAD) == 1
    assert note.splitlines()[0] == "Checked in run [2]."
    assert note.endswith(f"References: [1] X; [2] run {run}")


def test_an_id_already_listed_is_cited_by_its_number() -> None:
    """#4581: an id the References line lists is reused, never added again."""
    note = audit.readable_note("Closed after task c3636c8b retried.\n\nReferences: [1] 131993ba; [2] task c3636c8b")
    assert note.splitlines()[0] == "Closed after task [2] retried."
    assert note.count(audit.REFERENCES_HEAD) == 1
    assert note.endswith("References: [1] 131993ba; [2] task c3636c8b")


def test_a_plain_snake_case_word_stays_and_a_tool_still_moves() -> None:
    """#4581: only a word that reads as a tool or option key moves."""
    assert audit.readable_note("The tls_findings lines are stale.") == "The tls_findings lines are stale."
    note = audit.readable_note("The tls_findings lines came from find_assets_running and key act_now.")
    assert note.splitlines()[0] == "The tls_findings lines came from [1] and key [2]."
    assert note.endswith("References: [1] find_assets_running; [2] key act_now")


def test_the_markdown_headline_is_plain_text() -> None:
    assert audit.headline({"kind": "note", "reason": "**Done**\n- a\n- b"}) == "Done"
    assert audit.headline({"kind": "note", "reason": "See [the ticket](https://x.example/1) now."}) == (
        "See the ticket now."
    )
